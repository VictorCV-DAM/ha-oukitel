"""Oukitel DataUpdateCoordinator — supports LAN (push) and Cloud (poll) modes.

On startup the coordinator tries to locate the device on the local network.
If found and an authKey is available it runs in LAN mode: a persistent TCP
session pushes telemetry in real time and the update interval is used only
as a safety net to request a fresh read.  If LAN is unavailable it falls
back transparently to the existing cloud polling logic.
"""

from datetime import datetime, timedelta
import json
import logging
import time
import asyncio
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import AcceleronixCloudClient, OukitelAuthError, OukitelConnectionError
from .const import (
    CONF_AUTH_KEY,
    CONF_HOST,
    DEFAULT_BRIDGE_PORT,
    DEFAULT_CONNECTION_MODE,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_WAKE_INTERVAL,
    DOMAIN,
    MODE_AUTO,
    MODE_CLOUD,
    MODE_LAN,
    get_battery_capacity_wh,
)
from .local_scan import find_device_on_lan
from .local_session import LocalSession, LocalAuthError, LocalSessionError
from .auth_refresh import try_refresh_auth_key

_LOGGER = logging.getLogger(__name__)

_LAN_STALE_TIMEOUT = 90.0
_LAN_RECONNECT_DELAY = 2.0
_LAN_SILENT_MAX_DELAY = 45.0
_CLOUD_SNAPSHOT_INTERVAL = 60.0
_LAN_RETRY_INTERVAL = 10.0
_LAN_SILENCE_TIMEOUT = 90.0
_LAN_REARM_TIMEOUT = 45.0
_LAN_REARM_INTERVAL = 60.0

STATIC_METADATA_KEYS = (
    "temp",
    "inverter_temp",
    "BMS_Version",
    "AC_Version",
    "wifi_signal",
    "Frequency_Switchover",
    "ACvoltage_Switchover",
    "ac_charging_limit",
)


def _unpack_port_data(target: dict[str, Any]) -> None:
    """Unpack individual port metrics from LAN tags (6, 7, 8, 9) or Cloud TSL (AC_Info, USB_Info, etc.)."""
    def _parse_dict(val):
        if isinstance(val, dict):
            return val
        if isinstance(val, str):
            try:
                parsed = json.loads(val)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
        return {}

    # 1. AC Info: 1=ac_switch, 2=AC output power (W), 3=AC output voltage (V)
    ac_val = _parse_dict(target.get(6) or target.get("6") or target.get("AC_Info") or target.get("ac_data"))
    if ac_val:
        sw = ac_val.get(1) if 1 in ac_val else (ac_val.get("1") if "1" in ac_val else ac_val.get("ac_switch"))
        if sw is not None:
            target["ac_switch"] = bool(sw)
        p = ac_val.get(2) if 2 in ac_val else ac_val.get("2")
        if p is None and "ac1_output" in ac_val:
            try:
                p = float(ac_val["ac1_output"])
            except (ValueError, TypeError):
                p = 0
        v = ac_val.get(3) if 3 in ac_val else ac_val.get("3")
        if p is not None:
            target["ac_output_power"] = p
        if v is not None:
            target["ac_output_voltage"] = v

    # 2. USB Info: 1=usb_switch, 2=USB-A power (W), 3=USB-C QC power (W)
    usb_val = _parse_dict(target.get(7) or target.get("7") or target.get("USB_Info") or target.get("usb_data"))
    if usb_val:
        sw = usb_val.get(1) if 1 in usb_val else (usb_val.get("1") if "1" in usb_val else usb_val.get("usb_switch"))
        if sw is not None:
            target["usb_switch"] = bool(sw)
        usb_a = usb_val.get(2) if 2 in usb_val else usb_val.get("2")
        usb_c = usb_val.get(3) if 3 in usb_val else usb_val.get("3")
        if usb_a is None and "USB_QC1_output" in usb_val:
            try:
                usb_a = float(usb_val["USB_QC1_output"])
            except (ValueError, TypeError):
                pass
        if usb_c is None and "USB_QC2_output" in usb_val:
            try:
                usb_c = float(usb_val["USB_QC2_output"])
            except (ValueError, TypeError):
                pass
        if usb_a is not None:
            target["usb_a_power"] = usb_a
        if usb_c is not None:
            target["usb_c_qc_power"] = usb_c

    # 3. Type-C Info: 2=Type-C 1 (W), 5=Type-C 2 (W), 6=Type-C 3 (W), 7=Type-C 4 (W)
    typec_val = _parse_dict(target.get(8) or target.get("8") or target.get("TypeC_Info") or target.get("typec_data"))
    if typec_val:
        c1 = typec_val.get(2) if 2 in typec_val else typec_val.get("2")
        c2 = typec_val.get(5) if 5 in typec_val else typec_val.get("5")
        c3 = typec_val.get(6) if 6 in typec_val else typec_val.get("6")
        c4 = typec_val.get(7) if 7 in typec_val else typec_val.get("7")
        if c1 is None and "Typec1_output" in typec_val:
            try:
                c1 = float(typec_val["Typec1_output"])
            except (ValueError, TypeError):
                pass
        if c2 is None and "Typec2_output" in typec_val:
            try:
                c2 = float(typec_val["Typec2_output"])
            except (ValueError, TypeError):
                pass
        if c3 is None and "Typec3_output" in typec_val:
            try:
                c3 = float(typec_val["Typec3_output"])
            except (ValueError, TypeError):
                pass
        if c4 is None and "Typec4_output" in typec_val:
            try:
                c4 = float(typec_val["Typec4_output"])
            except (ValueError, TypeError):
                pass
        if c1 is not None:
            target["typec1_power"] = c1
        if c2 is not None:
            target["typec2_power"] = c2
        if c3 is not None:
            target["typec3_power"] = c3
        if c4 is not None:
            target["typec4_power"] = c4

    # 4. DC Info: 1=dc_switch, 2=DC Car output power (W), 3=voltage (V), 4=current (A)
    dc_val = _parse_dict(target.get(9) or target.get("9") or target.get("DC_Info") or target.get("dc_data"))
    if dc_val:
        sw = dc_val.get(1) if 1 in dc_val else (dc_val.get("1") if "1" in dc_val else dc_val.get("dc_switch"))
        if sw is not None:
            target["dc_switch"] = bool(sw)
        dc_p = dc_val.get(2) if 2 in dc_val else dc_val.get("2")
        if dc_p is None and "car1_output" in dc_val:
            try:
                dc_p = float(dc_val["car1_output"])
            except (ValueError, TypeError):
                pass
        dc_v = dc_val.get(3) if 3 in dc_val else dc_val.get("3")
        dc_a = dc_val.get(4) if 4 in dc_val else dc_val.get("4")
        if dc_p is not None:
            target["dc_output_power"] = dc_p
        if dc_v is not None:
            target["dc_output_voltage"] = dc_v
        if dc_a is not None:
            target["dc_output_current"] = dc_a

    # 5. Direct switch tags (LAN TTLV 43=ac_switch, 44=usb_switch, 46=dc_switch)
    for sw_k, sw_tag in (("ac_switch", 43), ("usb_switch", 44), ("dc_switch", 46)):
        if target.get(sw_tag) is not None:
            target[sw_k] = bool(target[sw_tag])
        elif target.get(str(sw_tag)) is not None:
            target[sw_k] = bool(target[str(sw_tag)])

    # Default all individual power sensors to 0 if not present yet (avoids Unknown states)
    for k in (
        "ac_output_power",
        "usb_a_power",
        "usb_c_qc_power",
        "typec1_power",
        "typec2_power",
        "typec3_power",
        "typec4_power",
        "dc_output_power",
    ):
        if k not in target or target[k] is None:
            target[k] = 0


def _build_paused_data(source: dict[str, Any] | None) -> dict[str, Any]:
    """Zero out active wattage, currents, remaining times, and outputs when paused while preserving battery SoC and temps."""
    data = dict(source or {})
    zero_fields = (
        "total_input_power",
        "total_output_power",
        "ac_input",
        "dc_input",
        "ac_output_power",
        "ac_output_voltage",
        "dc_output_power",
        "dc_output_voltage",
        "dc_output_current",
        "usb_a_power",
        "usb_c_qc_power",
        "typec1_power",
        "typec2_power",
        "typec3_power",
        "typec4_power",
        "remain_time",
        "remain_charging_time",
        "remaining_time",
    )
    for field in zero_fields:
        data[field] = 0

    # Also zero out numeric and string tags for remaining times and power
    for tag in (2, 3, 4, 5, 11, 12):
        data[tag] = 0
        data[str(tag)] = 0

    return data


class OukitelPredictiveTracker:
    """Calculates smoothed predictive discharge autonomy and charge time with a 15-minute moving average filter."""

    def __init__(self, client, window_seconds: float = 900.0) -> None:
        self.client = client
        self.window_seconds = window_seconds
        self.discharge_samples: list[tuple[float, float]] = []  # (monotonic_time, drain_w)
        self.charge_samples: list[tuple[float, float]] = []     # (monotonic_time, charge_w)
        self.operating_mode: str = "Idle"                       # "Discharging", "Charging", "Idle", "Full", "Paused", "Offline"

        self.smoothed_drain_w: float = 0.0
        self.smoothed_charge_w: float = 0.0
        self.empty_timestamp: datetime | None = None
        self.full_charge_timestamp: datetime | None = None
        self.smoothed_discharge_minutes: int | None = None
        self.smoothed_charge_minutes: int | None = None
        self.battery_remaining_wh: float = 0.0
        self.battery_needed_wh: float = 0.0
        self.battery_percentage: float = 0.0

    def update(self, data: dict[str, Any] | None) -> None:
        if not data or data.get("paused"):
            self.operating_mode = "Paused" if data and data.get("paused") else "Offline"
            self.empty_timestamp = None
            self.full_charge_timestamp = None
            self.smoothed_discharge_minutes = None
            self.smoothed_charge_minutes = None
            return

        def _to_float(v):
            try:
                return float(v) if v is not None else 0.0
            except (ValueError, TypeError):
                return 0.0

        now = time.monotonic()
        total_in = _to_float(data.get("total_input_power"))
        ac_in = _to_float(data.get("ac_input"))
        dc_in = _to_float(data.get("dc_input"))
        total_out = _to_float(data.get("total_output_power"))
        ac_out = _to_float(data.get("ac_output_power"))
        dc_out = _to_float(data.get("dc_output_power"))

        real_in = max(total_in, ac_in + dc_in)
        real_out = max(total_out, ac_out + dc_out)
        net_power = real_in - real_out

        raw_batt = data.get("battery_percentage")
        try:
            batt_pct = float(raw_batt) if raw_batt is not None else 0.0
        except (ValueError, TypeError):
            batt_pct = 0.0
        self.battery_percentage = batt_pct

        capacity_wh = get_battery_capacity_wh(self.client)
        self.battery_remaining_wh = round((batt_pct / 100.0) * capacity_wh, 1)
        self.battery_needed_wh = round(max(0.0, ((100.0 - batt_pct) / 100.0) * capacity_wh), 1)

        ac_mains_in = max(ac_in, total_in - dc_in)

        # Detect operating state
        if ac_mains_in > 10.0 and batt_pct >= 99.0:
            current_mode = "Full"
        elif net_power < -5.0 and batt_pct > 0 and not (ac_mains_in > 10.0 and net_power > -25.0):
            current_mode = "Discharging"
        elif net_power > 5.0 and batt_pct < 100:
            current_mode = "Charging"
        elif batt_pct >= 100 and net_power >= -5.0:
            current_mode = "Full"
        else:
            current_mode = "Idle"

        self.operating_mode = current_mode
        cutoff = now - self.window_seconds

        if current_mode == "Discharging":
            drain_w = abs(net_power)
            self.discharge_samples.append((now, drain_w))
            self.charge_samples.clear()
            self.discharge_samples = [(t, w) for t, w in self.discharge_samples if t >= cutoff]

            self.smoothed_drain_w = sum(w for _, w in self.discharge_samples) / len(self.discharge_samples)

            if self.smoothed_drain_w > 5.0 and self.battery_remaining_wh > 0:
                hours = self.battery_remaining_wh / self.smoothed_drain_w
                minutes = hours * 60.0
                self.smoothed_discharge_minutes = max(1, round(minutes))
                target_dt = dt_util.utcnow() + timedelta(minutes=self.smoothed_discharge_minutes)
                new_ts = target_dt.replace(second=0, microsecond=0)
                # 5-minute deadband prevents HA activity log spam from +-1 min load jitter
                if (
                    self.empty_timestamp is None
                    or abs((new_ts - self.empty_timestamp).total_seconds()) >= 300.0
                ):
                    self.empty_timestamp = new_ts
            else:
                self.smoothed_discharge_minutes = None
                self.empty_timestamp = None

            self.full_charge_timestamp = None
            self.smoothed_charge_minutes = None
            self.smoothed_charge_w = 0.0

        elif current_mode == "Charging":
            charge_w = net_power
            self.charge_samples.append((now, charge_w))
            self.discharge_samples.clear()
            self.charge_samples = [(t, w) for t, w in self.charge_samples if t >= cutoff]

            self.smoothed_charge_w = sum(w for _, w in self.charge_samples) / len(self.charge_samples)

            if self.smoothed_charge_w > 5.0 and self.battery_needed_wh > 0:
                hours = self.battery_needed_wh / self.smoothed_charge_w
                minutes = hours * 60.0
                self.smoothed_charge_minutes = max(1, round(minutes))
                target_dt = dt_util.utcnow() + timedelta(minutes=self.smoothed_charge_minutes)
                new_ts = target_dt.replace(second=0, microsecond=0)
                # 5-minute deadband prevents HA activity log spam from +-1 min charge jitter
                if (
                    self.full_charge_timestamp is None
                    or abs((new_ts - self.full_charge_timestamp).total_seconds()) >= 300.0
                ):
                    self.full_charge_timestamp = new_ts
            else:
                self.smoothed_charge_minutes = None
                self.full_charge_timestamp = None

            self.empty_timestamp = None
            self.smoothed_discharge_minutes = None
            self.smoothed_drain_w = 0.0

        else:  # Idle or Full
            if self.discharge_samples and (now - self.discharge_samples[-1][0] > 60.0):
                self.discharge_samples.clear()
                self.smoothed_drain_w = 0.0
            if self.charge_samples and (now - self.charge_samples[-1][0] > 60.0):
                self.charge_samples.clear()
                self.smoothed_charge_w = 0.0

            self.empty_timestamp = None
            self.full_charge_timestamp = None
            self.smoothed_discharge_minutes = None
            self.smoothed_charge_minutes = None


class OukitelDataCoordinator(DataUpdateCoordinator):
    """Fetches Oukitel station data; prefers LAN push, falls back to cloud polling."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: AcceleronixCloudClient,
        poll_interval: int = DEFAULT_POLL_INTERVAL,
        connection_mode: str = DEFAULT_CONNECTION_MODE,
        host: str | None = None,
        config_entry: ConfigEntry | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=poll_interval),
        )
        self.config_entry = config_entry
        self.client = client
        self.connection_mode = connection_mode
        self.last_wake_time: float = 0.0

        resolved_host = host
        if not resolved_host and config_entry:
            resolved_host = config_entry.options.get(CONF_HOST) or config_entry.data.get(CONF_HOST)
        self.lan_host: str | None = (
            resolved_host.strip()
            if (resolved_host and isinstance(resolved_host, str) and resolved_host.strip())
            else None
        )
        self.predictive_tracker = OukitelPredictiveTracker(client)

        self._lan_session: LocalSession | None = None
        self._lan_listen_task: asyncio.Task | None = None
        self.use_bridge: bool = False
        self._bridge = None
        self._bridge_absent_since: float | None = None
        self._bridge_first_pass: bool = True
        self._bridge_never_seen: bool = True
        self._lan_state: dict[int, Any] = {}
        self._lan_last_report: float | None = None
        self._stale_fingerprint: tuple | None = None
        self._lan_connected_at: float | None = None
        self._lan_active = False
        self._lan_has_valid_telemetry: bool = False
        self._lan_session_got_telemetry: bool = False
        self._lan_silent_sessions: int = 0
        self._lan_hibernating: bool = False
        self._lan_wake_event = asyncio.Event()
        self._last_cloud_online: bool = True
        self._created_at: float = time.monotonic()
        self._last_lan_attempt: float = time.monotonic()
        self._lan_setup_in_flight: bool = False
        self._lan_setup_attempts: int = 0
        self._lan_last_rearm: float = 0.0
        self._cached_auth_key: str | None = (
            getattr(client, "auth_key", None)
            or (config_entry.data.get(CONF_AUTH_KEY) if config_entry else None)
            or (config_entry.options.get(CONF_AUTH_KEY) if config_entry else None)
        )
        self._last_auth_refresh: float = 0.0
        self._paused: bool = False
        self._user_overrides: dict[str, tuple] = {}
        self._last_device_list_check: float = 0.0
        self.last_user_command_time: float = 0.0
        self._static_metadata: dict[str, Any] = {}
        self._last_cloud_snapshot: float = 0.0
        self._cloud_auth_failed: bool = False
        self._last_cloud_reconnect_attempt: float = 0.0
        self._cloud_reconnect_backoff: float = 60.0
        self._use_struct_switch_protocol: bool | None = None
        self._lan_flush_handle = None

    def async_set_updated_data(self, data: dict[str, Any]) -> None:
        """Update coordinator data and refresh predictive autonomy tracker."""
        if data:
            self._apply_user_overrides(data)
        if hasattr(self, "predictive_tracker") and self.predictive_tracker is not None:
            self.predictive_tracker.update(data)
        super().async_set_updated_data(data)

    @property
    def is_paused(self) -> bool:
        """Return True if communication with the power station is paused."""
        return self._paused

    def async_set_user_override(
        self, key: str, value: Any, ttl: float = 10.0, min_hold: float = 2.0
    ) -> None:
        """Record user command override so stale telemetry does not overwrite commanded state."""
        now = time.time()
        self.last_user_command_time = now
        self._user_overrides[key] = (value, now + ttl, now + min_hold)
        tag_map = {"ac_switch": 43, "usb_switch": 44, "dc_switch": 46}
        tag = tag_map.get(key)
        if tag is not None:
            self._user_overrides[tag] = (value, now + ttl, now + min_hold)
            self._user_overrides[str(tag)] = (value, now + ttl, now + min_hold)

        if self.data is not None:
            self.data[key] = value
            if tag is not None:
                self.data[tag] = value
                self.data[str(tag)] = value
        if self._lan_state is not None:
            self._lan_state[key] = value
            if tag is not None:
                self._lan_state[tag] = value
                self._lan_state[str(tag)] = value

    def async_clear_user_override(self, key: str) -> None:
        """Cancel user command override immediately (e.g. if cloud command failed)."""
        self._user_overrides.pop(key, None)
        tag_map = {"ac_switch": 43, "usb_switch": 44, "dc_switch": 46}
        tag = tag_map.get(key)
        if tag is not None:
            self._user_overrides.pop(tag, None)
            self._user_overrides.pop(str(tag), None)

    def _detect_switch_protocol(self) -> bool:
        """Detect whether the station uses nested STRUCT TSL tags (BP series/P5000) or flat tags (P-series)."""
        if self._use_struct_switch_protocol is not None:
            return self._use_struct_switch_protocol

        # 1. Explicit model check by product_key or name
        pk = (getattr(self.client, "product_key", None) or "").strip().lower()
        pn = (getattr(self.client, "product_name", None) or getattr(self.client, "device_name", "") or "").lower()

        # Known BP series (BP2000 Pro / BP2000) uses nested struct protocol
        if pk in ("p11ssr",) or "bp2000" in pn or ("2000" in pn and "bp" in pn):
            self._use_struct_switch_protocol = True
            return True

        # Known P-series (P2001 Plus / Plus-G2, P1000 Plus, P1500 Plus, P5000 Pro / P5000E Pro, etc.) use flat tags (43, 44, 46)
        if pk in ("p11wn7", "p11uve", "p11tzc", "p11tji") or any(x in pn for x in ("2001", "1000", "1500", "5000")):
            self._use_struct_switch_protocol = False
            return False

        # 2. Check telemetry signature:
        # If any flat switch tag (43, 44, 46) is present in telemetry, it is guaranteed to be FLAT
        for flat_tag in (43, 44, 46, "43", "44", "46"):
            if (self._lan_state and flat_tag in self._lan_state) or (self.data and flat_tag in self.data):
                self._use_struct_switch_protocol = False
                return False

        # 3. Default fallback to flat tags (standard across Oukitel P-series models)
        self._use_struct_switch_protocol = False
        return False

    async def async_send_switch_command(self, key: str, value: bool) -> bool:
        """Send switch command via instant LAN (sub-millisecond local dispatch) with Cloud fallback."""
        is_struct = self._detect_switch_protocol()

        for attempt in range(2):
            # 1. Instant direct LAN dispatch (<10ms local socket latency, zero cloud hops)
            if self._lan_active and self._lan_session:
                try:
                    if is_struct:
                        struct_map = {
                            "ac_switch": (6, 1),
                            "usb_switch": (7, 1),
                            "dc_switch": (9, 1),
                        }
                        if key in struct_map:
                            tag, subtag = struct_map[key]
                            await self._lan_session.send_write(tag, "struct", [(subtag, "bool", value)])
                            return True
                    else:
                        tag_map = {
                            "ac_switch": 43,
                            "usb_switch": 44,
                            "dc_switch": 46,
                        }
                        tag = tag_map.get(key)
                        if tag is not None:
                            await self._lan_session.send_write(tag, "bool", value)
                            return True
                except Exception as exc:
                    _LOGGER.debug("oukitel: LAN direct write failed (%s), trying fallback: %s", key, exc)

            # 2. Cloud control fallback (if LAN is offline, disconnected or write failed)
            if self.connection_mode != MODE_LAN and getattr(self.client, "access_token", None):
                try:
                    if is_struct:
                        cloud_struct_map = {
                            "ac_switch": "ac_data",
                            "usb_switch": "usb_data",
                            "dc_switch": "dc_data",
                        }
                        prop = cloud_struct_map.get(key)
                        cloud_payload = [{prop: {key: value}}] if prop else [{key: value}]
                    else:
                        cloud_payload = [{key: value}]

                    cloud_ok = await self.hass.async_add_executor_job(
                        self.client.control_device,
                        cloud_payload,
                    )
                    if cloud_ok:
                        _LOGGER.debug("oukitel: Switch command %s=%s sent via Cloud fallback", key, value)
                        return True
                except Exception as exc:
                    _LOGGER.debug("oukitel: Cloud switch fallback failed: %s", exc)

            if attempt < 1:
                await asyncio.sleep(0.5)

        return False

    def _apply_user_overrides(self, target: dict[str, Any]) -> None:
        """Apply active user overrides to incoming telemetry dictionary."""
        now = time.time()
        expired = []
        for k, entry in list(self._user_overrides.items()):
            if len(entry) == 3:
                v, until, min_hold = entry
            else:
                v, until = entry
                min_hold = 0.0

            if now < until:
                target[k] = v
                if k == "ac_switch":
                    target[43] = v
                    target["43"] = v
                    if 6 in target and isinstance(target[6], dict):
                        target[6][1] = 1 if v else 0
                        target[6]["1"] = 1 if v else 0
                        target[6]["ac_switch"] = v
                    if "6" in target and isinstance(target["6"], dict):
                        target["6"][1] = 1 if v else 0
                        target["6"]["1"] = 1 if v else 0
                        target["6"]["ac_switch"] = v
                    if "ac_data" in target and isinstance(target["ac_data"], dict):
                        target["ac_data"]["ac_switch"] = v
                elif k == "usb_switch":
                    target[44] = v
                    target["44"] = v
                    if 7 in target and isinstance(target[7], dict):
                        target[7][1] = 1 if v else 0
                        target[7]["1"] = 1 if v else 0
                        target[7]["usb_switch"] = v
                    if "7" in target and isinstance(target["7"], dict):
                        target["7"][1] = 1 if v else 0
                        target["7"]["1"] = 1 if v else 0
                        target["7"]["usb_switch"] = v
                    if "usb_data" in target and isinstance(target["usb_data"], dict):
                        target["usb_data"]["usb_switch"] = v
                elif k == "dc_switch":
                    target[46] = v
                    target["46"] = v
                    if 9 in target and isinstance(target[9], dict):
                        target[9][1] = 1 if v else 0
                        target[9]["1"] = 1 if v else 0
                        target[9]["dc_switch"] = v
                    if "9" in target and isinstance(target["9"], dict):
                        target["9"][1] = 1 if v else 0
                        target["9"]["1"] = 1 if v else 0
                        target["9"]["dc_switch"] = v
                    if "dc_data" in target and isinstance(target["dc_data"], dict):
                        target["dc_data"]["dc_switch"] = v
            else:
                expired.append(k)
        for k in expired:
            self._user_overrides.pop(k, None)

    async def async_set_paused(self, paused: bool) -> None:
        """Pause or resume polling, LAN connection, and wake-up commands."""
        if self._paused == paused:
            return
        self._paused = paused
        if paused:
            _LOGGER.info(
                "oukitel: Pausing integration — disconnecting LAN, stopping wake requests, setting active power to 0W"
            )
            await self.async_shutdown_lan()
            paused_data = _build_paused_data(self.data or self._lan_state)
            self._lan_state = paused_data
            self.async_set_updated_data(paused_data)
        else:
            _LOGGER.info(
                "oukitel: Resuming integration — re-establishing connection and requesting refresh"
            )
            self._lan_hibernating = False
            self._lan_silent_sessions = 0
            if self.connection_mode != MODE_CLOUD:
                self.hass.async_create_task(self.async_setup_lan(reason="resume"))
            await self.async_request_refresh()

    # ------------------------------------------------------------------
    # LAN lifecycle & Zero-Cloud Bridge
    # ------------------------------------------------------------------

    async def async_setup_bridge(self) -> bool:
        """Start the local fake cloud and put it in place of the LAN session."""
        if self._bridge is not None:
            return True
        from .cloud_bridge import CloudBridge

        self.hass.data.setdefault(DOMAIN, {})
        bridge_port = (
            self.config_entry.data.get("bridge_port", DEFAULT_BRIDGE_PORT)
            if self.config_entry
            else DEFAULT_BRIDGE_PORT
        )
        if "bridge" in self.hass.data[DOMAIN]:
            bridge = self.hass.data[DOMAIN]["bridge"]
            bridge.update_callbacks(self._on_lan_telemetry, self._on_bridge_conn)
            _LOGGER.info("oukitel: Reusing existing active fake cloud bridge on %s", bridge._port)
        else:
            bridge = CloudBridge(self.hass, self._on_lan_telemetry, self._on_bridge_conn, port=bridge_port)
            try:
                await bridge.start()
            except OSError as exc:
                _LOGGER.error("oukitel: fake cloud did not start: %s", exc)
                return False
            self.hass.data[DOMAIN]["bridge"] = bridge
        self._bridge = bridge
        self._lan_session = bridge
        self._lan_active = True
        self._lan_connected_at = time.monotonic()
        self._bridge_absent_since = time.monotonic()
        self._bridge_never_seen = not bridge.connected
        return True

    def _on_bridge_conn(self, connected: bool) -> None:
        """The station has connected to (or dropped off) the fake cloud."""
        if connected:
            self._lan_connected_at = time.monotonic()
            self._bridge_never_seen = False
            self._bridge_absent_since = None
            _LOGGER.info("oukitel: [Zero-Cloud] Station connection established on local broker")
        else:
            _LOGGER.info("oukitel: [Zero-Cloud] Station connection closed on local broker")
            if self._bridge_absent_since is None:
                self._bridge_absent_since = time.monotonic()

    async def async_setup_lan(self, reason: str = "startup") -> None:
        """Try to start LAN mode; silently skips if device not found on LAN or paused."""
        if self.use_bridge:
            _LOGGER.info("oukitel: [Zero-Cloud] Starting local broker session")
            await self.async_setup_bridge()
            return
        if self._paused:
            _LOGGER.debug("oukitel: Skipping LAN setup — integration is paused")
            return

        if self.connection_mode == MODE_CLOUD:
            _LOGGER.info("oukitel: Connection mode set to Cloud Only — skipping LAN setup")
            return

        if self._lan_setup_in_flight:
            _LOGGER.debug("oukitel: LAN setup already in flight — skipping concurrent attempt")
            return

        self._lan_setup_in_flight = True
        self._lan_setup_attempts += 1
        attempt = self._lan_setup_attempts
        _LOGGER.info(
            "oukitel: LAN setup attempt #%s (%s)%s",
            attempt,
            reason,
            " — previous session inactive" if reason == "auto_retry" else "",
        )
        try:
            if not self.client.device_key and getattr(self.client, "access_token", None):
                await self.hass.async_add_executor_job(self.client.fetch_device_info)

            # In Auto mode, if cloud confirms the station is powered off / offline, defer LAN setup
            if (
                self.connection_mode != MODE_LAN
                and getattr(self.client, "access_token", None)
                and not getattr(self.client, "is_online", True)
            ):
                _LOGGER.debug(
                    "oukitel: Station is confirmed offline via cloud device list — deferring initial LAN dial"
                )
                return

            host = self.lan_host
            if host:
                _LOGGER.info("oukitel: Using configured static host %s for LAN connection", host)
            else:
                _LOGGER.info("oukitel: Scanning LAN for device %s …", self.client.device_key)
                host = await find_device_on_lan(self.client.device_key or "")
                if not host:
                    _LOGGER.info("oukitel: Device not found on LAN — running in cloud mode")
                    return
                self.lan_host = host
                if (
                    self.config_entry
                    and not self.config_entry.options.get(CONF_HOST)
                    and self.config_entry.data.get(CONF_HOST) != host
                ):
                    new_data = dict(self.config_entry.data)
                    new_data[CONF_HOST] = host
                    self.hass.config_entries.async_update_entry(self.config_entry, data=new_data)

            auth_key = getattr(self.client, "auth_key", None) or self._cached_auth_key
            if not auth_key and getattr(self.client, "access_token", None):
                auth_key = await self.hass.async_add_executor_job(self.client.fetch_auth_key)
            if not auth_key:
                auth_key = self._cached_auth_key
            if not auth_key:
                _LOGGER.info("oukitel: authKey unavailable — running in cloud mode")
                return
            self._cached_auth_key = auth_key

            if (
                self.config_entry
                and auth_key
                and (
                    self.config_entry.data.get(CONF_AUTH_KEY) != auth_key
                    or self.config_entry.options.get(CONF_AUTH_KEY) not in (None, auth_key)
                )
            ):
                new_data = dict(self.config_entry.data)
                new_data[CONF_AUTH_KEY] = auth_key
                new_options = dict(self.config_entry.options)
                if CONF_AUTH_KEY in new_options:
                    new_options[CONF_AUTH_KEY] = auth_key
                self.hass.config_entries.async_update_entry(
                    self.config_entry, data=new_data, options=new_options
                )

            # Seed initial state and static diagnostics (temp, BMS_Version, AC_Version, etc.) from Cloud shadow
            if getattr(self.client, "access_token", None):
                try:
                    cloud_snapshot = await self.hass.async_add_executor_job(self.client.get_telemetry)
                    if cloud_snapshot:
                        for k, val in cloud_snapshot.items():
                            if val is not None:
                                self._lan_state[k] = val
                        for k in STATIC_METADATA_KEYS:
                            val = cloud_snapshot.get(k)
                            if val is not None:
                                self._static_metadata[k] = val
                                self._lan_state[k] = val
                        if "temp" in cloud_snapshot and "inverter_temp" not in self._static_metadata:
                            self._static_metadata["inverter_temp"] = cloud_snapshot["temp"]
                            self._lan_state["inverter_temp"] = cloud_snapshot["temp"]
                        _unpack_port_data(self._lan_state)
                        self._last_cloud_snapshot = time.monotonic()
                except Exception as exc:
                    _LOGGER.debug("oukitel: Could not seed initial telemetry from cloud: %s", exc)

            _LOGGER.info("oukitel: Device found at %s — starting LAN session", host)
            await self._start_lan_session(host, auth_key)
        finally:
            self._lan_setup_in_flight = False

    async def _start_lan_session(self, host: str, auth_key: str) -> None:
        session = LocalSession(
            host=host,
            auth_key_b64=auth_key,
            on_telemetry=self._on_lan_telemetry,
        )
        self._lan_session = session
        try:
            await session.connect()
        except (LocalSessionError, LocalAuthError) as exc:
            if isinstance(exc, LocalAuthError):
                alt_key = None
                if self.config_entry:
                    d_k = self.config_entry.data.get(CONF_AUTH_KEY)
                    o_k = self.config_entry.options.get(CONF_AUTH_KEY)
                    if d_k and d_k != auth_key:
                        alt_key = d_k
                    elif o_k and o_k != auth_key:
                        alt_key = o_k
                if alt_key:
                    _LOGGER.info("oukitel: LAN auth failed with key, trying alternate stored key...")
                    self._cached_auth_key = alt_key
                    if self._lan_session is session:
                        self._lan_session = None
                    await self._start_lan_session(host, alt_key)
                    return

                refreshed, new_key, last = await try_refresh_auth_key(
                    self.client,
                    auth_key,
                    self._last_auth_refresh,
                    time.monotonic(),
                    self.hass.async_add_executor_job,
                )
                self._last_auth_refresh = last
                if refreshed and new_key:
                    self._cached_auth_key = new_key
                    if self.config_entry:
                        new_data = dict(self.config_entry.data)
                        new_data[CONF_AUTH_KEY] = new_key
                        new_options = dict(self.config_entry.options)
                        new_options[CONF_AUTH_KEY] = new_key
                        self.hass.config_entries.async_update_entry(
                            self.config_entry, data=new_data, options=new_options
                        )
                    if self._lan_session is session:
                        self._lan_session = None
                    await self._start_lan_session(host, new_key)
                    return
            if self.connection_mode == MODE_LAN:
                _LOGGER.error(
                    "oukitel: LAN session failed to connect to %s: %s (Solo LAN mode — Cloud fallback disabled)",
                    host, exc,
                )
            else:
                _LOGGER.warning("oukitel: LAN session failed to start: %s — using cloud", exc)
            if self._lan_session is session:
                self._lan_session = None
            return

        self._lan_active = True
        self._lan_connected_at = time.monotonic()
        self._lan_session_got_telemetry = False
        # Initialize _lan_last_report on the very first session; if telemetry is
        # already stale, a silent TCP handshake must NOT clear telemetry_stale!
        if self._lan_last_report is None:
            self._lan_last_report = time.monotonic()
        _LOGGER.info("oukitel: LAN session established and active with %s!", host)
        self._lan_listen_task = asyncio.ensure_future(self._lan_read_loop(host, auth_key))
        try:
            await session.request_read()
            _LOGGER.debug("oukitel: Initial LAN telemetry read requested")
        except Exception as read_exc:
            _LOGGER.debug("oukitel: Initial request_read notice: %s", read_exc)

    async def _lan_read_loop(self, host: str, auth_key: str) -> None:
        reconnect_delay = _LAN_RECONNECT_DELAY
        reported_disconnect = False
        short_sessions = 0
        while True:
            if self._paused:
                _LOGGER.debug("oukitel: LAN read loop stopped because integration is paused")
                break
            try:
                await self._lan_session.read_loop()
            except Exception as exc:
                _LOGGER.debug("oukitel: LAN read loop ended: %s", exc)

            was_recycled = bool(self._lan_session and getattr(self._lan_session, "recycled", False))
            session_duration = (
                time.monotonic() - self._lan_connected_at
                if self._lan_connected_at > 0
                else 0.0
            )
            if self._lan_session:
                await self._lan_session.close()
                self._lan_session = None

            if not was_recycled:
                self._lan_active = False
            if was_recycled:
                self._lan_silent_sessions = 0
                short_sessions = 0
                self._lan_hibernating = False
                reconnect_delay = _LAN_RECONNECT_DELAY
                reported_disconnect = False
            elif self._lan_session_got_telemetry:
                self._lan_silent_sessions = 0
                self._lan_hibernating = False
                reported_disconnect = False
                # Progressive backoff if sessions die repeatedly in < 3 minutes (flapping Wi-Fi storm)
                if session_duration < 180.0:
                    short_sessions += 1
                    reconnect_delay = 15.0 if short_sessions == 1 else (45.0 if short_sessions == 2 else 180.0)
                    _LOGGER.warning(
                        "oukitel: Short-lived LAN session #%d (%.1fs < 180s) — cooling off for %.0fs",
                        short_sessions,
                        session_duration,
                        reconnect_delay,
                    )
                else:
                    short_sessions = 0
                    reconnect_delay = 10.0
            else:
                self._lan_silent_sessions += 1
                self._lan_has_valid_telemetry = False
                reconnect_delay = min(max(reconnect_delay, 15.0) * 2.0, 180.0)

            # If LAN stream drops unexpectedly (not a planned 30m recycle), request cloud poll in AUTO mode
            if not was_recycled and self.connection_mode == MODE_AUTO and getattr(self.client, "access_token", None):
                self.hass.async_create_task(self.async_request_refresh())

            if self._paused:
                break

            if not was_recycled and not reported_disconnect:
                _LOGGER.info(
                    "oukitel: LAN disconnected — retrying connection in background (initial delay %.1fs)",
                    reconnect_delay,
                )
                reported_disconnect = True
            else:
                _LOGGER.debug("oukitel: LAN waiting to reconnect in %.1fs", reconnect_delay)

            self._lan_wake_event.clear()
            try:
                await asyncio.wait_for(self._lan_wake_event.wait(), timeout=reconnect_delay)
            except asyncio.TimeoutError:
                pass

            if self._paused:
                break

            # Re-scan or retry static host
            if self.lan_host:
                target = self.lan_host
            else:
                host_new = await find_device_on_lan(self.client.device_key or "")
                target = host_new or host
            self._lan_session = LocalSession(
                host=target,
                auth_key_b64=auth_key,
                on_telemetry=self._on_lan_telemetry,
            )
            try:
                await self._lan_session.connect()
                self._lan_active = True
                self._lan_connected_at = time.monotonic()
                self._lan_session_got_telemetry = False
                _LOGGER.info("oukitel: LAN session re-established with %s!", target)
                try:
                    await self._lan_session.request_read()
                except Exception as read_exc:
                    _LOGGER.debug("oukitel: Reconnect request_read notice: %s", read_exc)
            except (LocalSessionError, LocalAuthError) as exc:
                _LOGGER.debug("oukitel: LAN reconnect attempt failed: %s", exc)
                if isinstance(exc, LocalAuthError):
                    alt_key = None
                    if self.config_entry:
                        d_k = self.config_entry.data.get(CONF_AUTH_KEY)
                        o_k = self.config_entry.options.get(CONF_AUTH_KEY)
                        if d_k and d_k != auth_key:
                            alt_key = d_k
                        elif o_k and o_k != auth_key:
                            alt_key = o_k
                    if alt_key:
                        _LOGGER.info("oukitel: LAN reconnect auth failed, trying alternate stored key...")
                        auth_key = alt_key
                        self._cached_auth_key = alt_key
                        continue

                    refreshed, new_key, last = await try_refresh_auth_key(
                        self.client,
                        auth_key,
                        self._last_auth_refresh,
                        time.monotonic(),
                        self.hass.async_add_executor_job,
                    )
                    self._last_auth_refresh = last
                    if refreshed and new_key:
                        auth_key = new_key
                        self._cached_auth_key = new_key
                        if self.config_entry:
                            new_data = dict(self.config_entry.data)
                            new_data[CONF_AUTH_KEY] = new_key
                            new_options = dict(self.config_entry.options)
                            new_options[CONF_AUTH_KEY] = new_key
                            self.hass.config_entries.async_update_entry(
                                self.config_entry, data=new_data, options=new_options
                            )
                self._lan_session = None
                self._lan_active = False
                reconnect_delay = min(max(reconnect_delay, 15.0) * 1.5, 180.0)
                continue

    def _telemetry_is_stale(self) -> bool:
        """Return True when the LAN session is alive but silent for too long."""
        if self._lan_last_report is None:
            return False
        return (time.monotonic() - self._lan_last_report) > _LAN_STALE_TIMEOUT

    @property
    def telemetry_stale(self) -> bool:
        """Live staleness, not a value copied into a coordinator snapshot."""
        return self._telemetry_is_stale()

    @property
    def last_telemetry_age(self) -> int | None:
        """Seconds since the last LAN report, evaluated live."""
        if self._lan_last_report is None:
            return None
        return int(max(0.0, time.monotonic() - self._lan_last_report))

    def _apply_telemetry_freshness(self, data: dict, cloud: bool = False) -> None:
        """Annotate data with staleness, preserving it across a cloud fallback.

        A cloud poll can return the same frozen values indefinitely. Once the
        LAN stream has gone silent, keep the stale flag until the cloud actually
        reports a different battery/power/temperature fingerprint.
        """
        if self._lan_last_report is None:
            data.setdefault("telemetry_stale", False)
            data["last_telemetry_age"] = None
            return

        age = max(0.0, time.monotonic() - self._lan_last_report)
        stale = age > _LAN_STALE_TIMEOUT
        if cloud and stale:
            fingerprint = tuple(
                data.get(k)
                for k in (
                    "battery_percentage",
                    "total_input_power",
                    "total_output_power",
                    "temp",
                )
            )
            if self._stale_fingerprint is None:
                self._stale_fingerprint = fingerprint
            elif fingerprint != self._stale_fingerprint:
                # The cloud has fresh values again: treat this as a new report.
                self._lan_last_report = time.monotonic()
                self._stale_fingerprint = None
                age = 0.0
                stale = False
                if self.connection_mode == MODE_AUTO and not self._lan_active:
                    self._lan_hibernating = False
                    self._lan_silent_sessions = 0
                    self._last_lan_attempt = time.monotonic()
                    _LOGGER.info("oukitel: Cloud telemetry resumed — waking LAN client immediately")
                    if self._lan_listen_task and not self._lan_listen_task.done():
                        self._lan_wake_event.set()
                    else:
                        self.hass.async_create_task(self.async_setup_lan(reason="cloud_telemetry_resumed"))

        data["telemetry_stale"] = stale
        data["last_telemetry_age"] = int(age)

    def _on_lan_telemetry(self, fields: dict[int, Any]) -> None:
        if self._paused:
            return
        self._lan_last_report = time.monotonic()
        self._lan_session_got_telemetry = True
        self._lan_silent_sessions = 0
        self._lan_hibernating = False
        self._stale_fingerprint = None
        
        # Base LAN tag mapping to HA sensor keys
        tag_map = {
            1: "battery_percentage",
            2: "remain_time",
            3: "remain_charging_time",
            4: "total_input_power",
            5: "total_output_power",
            11: "ac_input",
            12: "dc_input",
            14: "temp",
            20: "ac_charging_limit",
            27: "Frequency_Switchover",
            28: "ACvoltage_Switchover",
            31: "AC_Version",
            33: "inverter_temp",
            34: "BMS_Version",
            43: "ac_switch",
            44: "usb_switch",
            46: "dc_switch",
        }
        
        current_data = dict(self.data or {})
        if self._lan_state:
            current_data.update(self._lan_state)

        numeric_keys = {
            "battery_percentage",
            "remain_time",
            "remain_charging_time",
            "total_input_power",
            "total_output_power",
            "ac_input",
            "dc_input",
            "temp",
            "inverter_temp",
            "ac_charging_limit",
        }

        for tag, val in fields.items():
            if tag in tag_map:
                key = tag_map[tag]
                # Guard against string/metadata tag pollution in numeric sensors
                if key in numeric_keys:
                    try:
                        val = float(val)
                    except (ValueError, TypeError):
                        _LOGGER.debug(
                            "oukitel: Ignoring non-numeric value for %s (tag %s): %r",
                            key,
                            tag,
                            val,
                        )
                        continue
                # Filter out transient 0% battery glitch from handshake frames if previous was > 5%
                # Legitimate slow discharge down to 0% (<= 5.0%) is preserved and accepted
                if key == "battery_percentage" and val == 0:
                    prev_batt = current_data.get("battery_percentage")
                    if prev_batt is not None and prev_batt > 5.0:
                        _LOGGER.debug(
                            "oukitel: Ignoring transient 0%% battery frame (previous valid was %s%%)",
                            prev_batt,
                        )
                        continue
                current_data[key] = val
                if tag == 14:
                    current_data["inverter_temp"] = current_data.get("inverter_temp") or val
                    self._static_metadata["temp"] = val
                    self._static_metadata["inverter_temp"] = self._static_metadata.get("inverter_temp") or val
                elif tag == 33:
                    current_data["temp"] = current_data.get("temp") or val
                    self._static_metadata["inverter_temp"] = val
                    self._static_metadata["temp"] = self._static_metadata.get("temp") or val
                elif key in STATIC_METADATA_KEYS:
                    self._static_metadata[key] = val
            if tag == 2:
                current_data["remaining_time"] = val
            current_data[str(tag)] = val
            if tag in (6, 7, 8, 9, 43, 44, 46):
                current_data[tag] = val

        # Ensure static metadata (temp, versions, switchovers, wifi signal) is always preserved
        for k, v in self._static_metadata.items():
            if k not in current_data or current_data[k] is None:
                current_data[k] = v

        _unpack_port_data(current_data)
        self._apply_user_overrides(current_data)

        if current_data.get("battery_percentage") is not None:
            self._lan_has_valid_telemetry = True

        # A live frame always clears the stale snapshot; availability also
        # consults the live property so a late snapshot cannot keep it hidden.
        current_data["telemetry_stale"] = False
        current_data["last_telemetry_age"] = 0
        self._lan_state = current_data
        # Debounce coordinator updates to coalesce high-frequency multi-packet TTLV bursts
        if self._lan_flush_handle is None:
            self._lan_flush_handle = self.hass.loop.call_later(
                0.25, self._flush_lan_telemetry
            )

    def _flush_lan_telemetry(self) -> None:
        self._lan_flush_handle = None
        if self._lan_state and not self._paused:
            self.async_set_updated_data(dict(self._lan_state))

    async def async_shutdown_lan(self) -> None:
        if self._lan_flush_handle is not None:
            self._lan_flush_handle.cancel()
            self._lan_flush_handle = None
        if self._lan_listen_task and not self._lan_listen_task.done():
            self._lan_listen_task.cancel()
            try:
                await self._lan_listen_task
            except asyncio.CancelledError:
                pass
        if self._lan_session and self._lan_session is not self._bridge:
            await self._lan_session.close()
            self._lan_session = None
        if self._bridge is not None:
            await self._bridge.close()
            self._bridge = None
        self._lan_active = False
        self._lan_has_valid_telemetry = False
        self._lan_last_rearm = 0.0

    async def _async_rearm_lan(self) -> bool:
        """Re-arm high-frequency telemetry subscription on an existing silent socket."""
        session = self._lan_session
        if session is None:
            return False
        self._lan_last_rearm = time.monotonic()
        _LOGGER.debug(
            "oukitel: LAN telemetry silent > %.1fs — re-arming subscription on existing socket",
            _LAN_REARM_TIMEOUT,
        )
        try:
            await session.resubscribe()
        except Exception as exc:
            _LOGGER.debug("oukitel: LAN re-arm failed: %s", exc)
            return False
        return True

    async def _force_lan_reconnect(self) -> None:
        """Drop a silent session so the background read loop cleanly reconnects."""
        if self.use_bridge:
            _LOGGER.info(
                "oukitel: [Zero-Cloud] Local broker telemetry silent for > %.1fs — resetting client socket (keeping broker server listening)",
                _LAN_STALE_TIMEOUT,
            )
            self._lan_has_valid_telemetry = False
            if self._bridge is not None:
                self._bridge.disconnect_client()
            return

        _LOGGER.info(
            "oukitel: LAN session silent for > %.1fs (no telemetry) — dropping socket to force clean reconnect",
            _LAN_SILENCE_TIMEOUT,
        )
        # Preserve _lan_last_report so telemetry_stale remains True across cloud fallback
        # until a genuine LAN frame or new cloud telemetry fingerprint arrives.
        self._lan_active = False
        self._lan_has_valid_telemetry = False
        self._lan_last_rearm = 0.0
        if self._lan_session is not None:
            try:
                await self._lan_session.close()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # DataUpdateCoordinator
    # ------------------------------------------------------------------

    async def _async_update_data(self) -> dict:
        if self._paused:
            _LOGGER.debug("oukitel: Polling skipped — integration is paused (returning zeroed power metrics)")
            return _build_paused_data(self.data or self._lan_state)

        # In Auto or Solo LAN mode, if LAN session is dead or never started, periodically retry starting LAN
        now = time.monotonic()
        retry_interval = 30.0 if self.connection_mode == MODE_LAN else _LAN_RETRY_INTERVAL
        if (
            self.connection_mode in (MODE_AUTO, MODE_LAN)
            and not self.use_bridge
            and not self._lan_active
            and (self._lan_listen_task is None or self._lan_listen_task.done())
            and (now - self._last_lan_attempt >= retry_interval)
        ):
            self._last_lan_attempt = now
            self._lan_hibernating = False
            self._lan_silent_sessions = 0
            self.hass.async_create_task(self.async_setup_lan(reason="auto_retry"))

        if self.connection_mode == MODE_CLOUD:
            data = await self._update_cloud()
        elif self.use_bridge or self.connection_mode == MODE_ZERO_CLOUD:
            if self._lan_active and self._lan_has_valid_telemetry and self._lan_state:
                data = await self._update_lan()
            else:
                data = await self._update_lan_offline()
        elif self._lan_active and self._lan_has_valid_telemetry and self._lan_state:
            data = await self._update_lan()
        elif self.connection_mode == MODE_LAN or not getattr(self.client, "access_token", None):
            # If LAN session is initializing in the background during setup or running offline, request read and wait
            if self._lan_session and not self._lan_state:
                try:
                    await self._lan_session.request_read()
                except Exception:
                    pass

            for _ in range(30):
                if self._lan_active and self._lan_state:
                    data = await self._update_lan()
                    break
                await asyncio.sleep(0.1)
            else:
                if self._lan_active and self._lan_state:
                    data = await self._update_lan()
                else:
                    data = await self._update_lan_offline()
        else:
            data = await self._update_cloud()

        if hasattr(self, "predictive_tracker") and self.predictive_tracker is not None:
            self.predictive_tracker.update(data)

        return data

    async def _update_lan_offline(self) -> dict:
        """Provide baseline operational data when booting offline or when LAN session is disconnected."""
        data = dict(self._lan_state)
        if self.data:
            data.update(self.data)
        is_connected = bool(self._bridge.connected) if self.use_bridge and self._bridge else bool(self._lan_active)
        data["online"] = is_connected
        data.setdefault("wifi_signal", -60)
        data.setdefault("battery_soc", 0)
        data.setdefault("total_input_power", 0)
        data.setdefault("total_output_power", 0)
        data.setdefault("ac_output_power", 0)
        data.setdefault("dc_output_power", 0)
        data.setdefault("usb_power", 0)
        data.setdefault("charging_time", 0)
        data.setdefault("remaining_time", 0)
        data.setdefault("ac_switch", False)
        data.setdefault("dc_switch", False)
        data.setdefault("usb_switch", False)
        for k, v in self._static_metadata.items():
            if k not in data or data[k] is None:
                data[k] = v
        if not is_connected and self._lan_last_report is None:
            age = max(0.0, time.monotonic() - getattr(self, "_created_at", time.monotonic()))
            data["telemetry_stale"] = age > _LAN_STALE_TIMEOUT
            data["last_telemetry_age"] = round(age, 1)
        else:
            self._apply_telemetry_freshness(data)
        self._apply_user_overrides(data)
        return data

    async def _update_lan(self) -> dict:
        if self._paused:
            return _build_paused_data(self._lan_state or self.data)

        now = time.monotonic()
        stale = (
            self._lan_last_report is not None
            and (now - self._lan_last_report) > _LAN_STALE_TIMEOUT
        )
        if stale:
            _LOGGER.warning(
                "oukitel: %s telemetry silent (>%.1fs) — dropping socket to reconnect%s",
                "Zero-Cloud broker" if self.use_bridge else "LAN",
                _LAN_STALE_TIMEOUT,
                "" if self.use_bridge or self.connection_mode == MODE_LAN else " and falling back to cloud",
            )
            await self._force_lan_reconnect()
            if not self.use_bridge and self.connection_mode != MODE_LAN and getattr(self.client, "access_token", None):
                return await self._update_cloud()
            if self.use_bridge:
                return await self._update_lan_offline()

        if not self._lan_state:
            for _ in range(20):
                if self._lan_state:
                    break
                await asyncio.sleep(0.1)

        if not self._lan_state:
            if self.data:
                return dict(self.data)
            return await self._update_lan_offline()


        data = dict(self._lan_state)
        self._apply_telemetry_freshness(data)
        # Preserve static/cloud-only diagnostic tags from metadata cache and prior state
        for k, v in self._static_metadata.items():
            if k not in data or data[k] is None:
                data[k] = v
        if self.data:
            for k in STATIC_METADATA_KEYS:
                if k in self.data and (k not in data or data[k] is None):
                    data[k] = self.data[k]
        self._apply_user_overrides(data)

        # Trigger background cloud shadow refresh every 60s in auto/cloud mode
        now = time.monotonic()
        if (
            self.connection_mode != MODE_LAN
            and (now - self._last_cloud_snapshot) >= _CLOUD_SNAPSHOT_INTERVAL
        ):
            self.hass.async_create_task(self._async_refresh_cloud_shadow())

        return data

    async def _async_refresh_cloud_shadow(self) -> None:
        """Periodic background refresh of cloud-only metrics (temp, wifi_signal, versions) while LAN runs."""
        if self._paused or self._cloud_auth_failed:
            return

        now = time.monotonic()

        # If started offline, attempt to reconnect to cloud opportunistically with backoff
        if not getattr(self.client, "access_token", None):
            if (now - self._last_cloud_reconnect_attempt) < self._cloud_reconnect_backoff:
                return
            self._last_cloud_reconnect_attempt = now
            try:
                logged_in = await self.hass.async_add_executor_job(self.client.login)
                if not logged_in:
                    return
                self._cloud_reconnect_backoff = 60.0
                await self.hass.async_add_executor_job(self.client.fetch_device_info)
                _LOGGER.info("oukitel: Successfully reconnected to Oukitel cloud after offline startup")
                if (
                    self.config_entry
                    and self.client.auth_key
                    and self.config_entry.data.get(CONF_AUTH_KEY) != self.client.auth_key
                ):
                    new_data = dict(self.config_entry.data)
                    new_data[CONF_AUTH_KEY] = self.client.auth_key
                    self.hass.config_entries.async_update_entry(self.config_entry, data=new_data)
            except OukitelAuthError as exc:
                _LOGGER.error("oukitel: Cloud authentication failure during reconnect: %s", exc)
                self._cloud_auth_failed = True
                if self.config_entry:
                    self.config_entry.async_start_reauth(self.hass)
                return
            except (OukitelConnectionError, Exception) as exc:
                self._cloud_reconnect_backoff = min(self._cloud_reconnect_backoff * 2, 900.0)
                _LOGGER.debug(
                    "oukitel: Opportunistic cloud reconnect failed (backing off for %.0fs): %s",
                    self._cloud_reconnect_backoff,
                    exc,
                )
                return

        self._last_cloud_snapshot = now
        try:
            cloud_snapshot = await self.hass.async_add_executor_job(self.client.get_telemetry)
            if cloud_snapshot:
                updated = False
                for k in STATIC_METADATA_KEYS:
                    val = cloud_snapshot.get(k)
                    if val is not None and self._static_metadata.get(k) != val:
                        self._static_metadata[k] = val
                        if self._lan_state is not None:
                            self._lan_state[k] = val
                        updated = True
                if "temp" in cloud_snapshot and "inverter_temp" not in self._static_metadata:
                    self._static_metadata["inverter_temp"] = cloud_snapshot["temp"]
                    if self._lan_state is not None:
                        self._lan_state["inverter_temp"] = cloud_snapshot["temp"]
                    updated = True

                if updated and self.data:
                    merged = dict(self.data)
                    for k in STATIC_METADATA_KEYS:
                        if k in self._static_metadata:
                            merged[k] = self._static_metadata[k]
                    self.async_set_updated_data(merged)
        except OukitelAuthError as exc:
            _LOGGER.error("oukitel: Cloud authentication failed in background refresh: %s", exc)
            self._cloud_auth_failed = True
            if self.config_entry:
                self.config_entry.async_start_reauth(self.hass)
        except Exception as exc:
            _LOGGER.debug("oukitel: Cloud shadow refresh notice: %s", exc)

    async def _update_cloud(self) -> dict:
        if self._paused:
            return _build_paused_data(self.data)

        now = time.time()
        # Periodically refresh device list from cloud (every 60s) to keep onlineStatus accurate
        if now - self._last_device_list_check >= 60.0:
            self._last_device_list_check = now
            try:
                await self.hass.async_add_executor_job(self.client.fetch_device_info)
            except OukitelAuthError as err:
                _LOGGER.error("oukitel: Authentication failed during device info fetch: %s", err)
                raise ConfigEntryAuthFailed(f"Oukitel Cloud authentication failed: {err}") from err
            except Exception as exc:
                _LOGGER.debug("oukitel: Cloud device list check notice: %s", exc)

        # If device is reported offline in userDeviceList, do not send keep-alive or expect live telemetry
        if not getattr(self.client, "is_online", True):
            self._last_cloud_online = False
            _LOGGER.debug("oukitel: Device is offline on Cloud gateway")
            offline_data = _build_paused_data(self.data)
            offline_data["online"] = False
            return offline_data

        if not self._last_cloud_online:
            self._last_cloud_online = True
            if self.connection_mode == MODE_AUTO and not self._lan_active:
                self._lan_hibernating = False
                self._lan_silent_sessions = 0
                self._last_lan_attempt = time.monotonic()
                _LOGGER.info("oukitel: Station reconnected to Cloud after offline state — waking LAN client")
                if self._lan_listen_task and not self._lan_listen_task.done():
                    self._lan_wake_event.set()
                else:
                    self.hass.async_create_task(self.async_setup_lan(reason="cloud_reconnected"))

        try:
            data = await self.hass.async_add_executor_job(self.client.get_telemetry)
        except OukitelAuthError as err:
            _LOGGER.error("oukitel: Authentication failed during telemetry fetch: %s", err)
            raise ConfigEntryAuthFailed(f"Oukitel Cloud authentication failed: {err}") from err
        except OukitelConnectionError as exc:
            _LOGGER.warning("oukitel: Cloud network communication error: %s", exc)
            raise UpdateFailed(f"Failed to communicate with Oukitel Cloud: {exc}") from exc
        except Exception as exc:
            _LOGGER.warning("oukitel: Unexpected exception fetching cloud telemetry: %s", exc)
            raise UpdateFailed(f"Failed to communicate with Oukitel Cloud: {exc}") from exc

        if not data:
            # Device might have just gone offline, verify immediately via userDeviceList
            try:
                await self.hass.async_add_executor_job(self.client.fetch_device_info)
            except OukitelAuthError as err:
                raise ConfigEntryAuthFailed(f"Oukitel Cloud authentication failed: {err}") from err
            except Exception:
                pass

            if not getattr(self.client, "is_online", True):
                self._last_cloud_online = False
                _LOGGER.info("oukitel: Device confirmed offline via userDeviceList")
                offline_data = _build_paused_data(self.data)
                offline_data["online"] = False
                return offline_data

        can_wake = (
            (self.connection_mode == MODE_CLOUD or (self.connection_mode == MODE_AUTO and self._lan_connected_at == 0.0))
            and (now - self.last_user_command_time) >= 15.0
        )
        wake_interval = DEFAULT_WAKE_INTERVAL if self.connection_mode == MODE_CLOUD else 120.0
        if can_wake and (now - self.last_wake_time >= wake_interval):
            needs_wake = (
                not data
                or data.get("high_frequency_reporting") in ("0", 0, None)
                or (self.data and self.data.get("telemetry_stale"))
            )
            if needs_wake:
                try:
                    await self.hass.async_add_executor_job(self.client.wake_device)
                    self.last_wake_time = time.time()
                    fresh_data = await self.hass.async_add_executor_job(self.client.get_telemetry)
                    if fresh_data:
                        data = fresh_data
                except OukitelAuthError as err:
                    raise ConfigEntryAuthFailed(f"Oukitel Cloud authentication failed: {err}") from err
                except Exception as exc:
                    _LOGGER.debug("oukitel: Cloud wake notice: %s", exc)

        if not data:
            raise UpdateFailed("Failed to communicate with Oukitel Cloud")

        merged = dict(self.data or {})
        merged.update(data)
        for k in STATIC_METADATA_KEYS:
            if k in merged and merged[k] is not None:
                self._static_metadata[k] = merged[k]
        _unpack_port_data(merged)
        self._apply_user_overrides(merged)
        self._apply_telemetry_freshness(merged, cloud=True)

        return merged
