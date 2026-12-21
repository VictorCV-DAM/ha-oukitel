import asyncio
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock

# Mock homeassistant namespace so unit tests can run in environments without HA installed
if "homeassistant" not in sys.modules:
    ha = types.ModuleType("homeassistant")
    ha.__path__ = []
    sys.modules["homeassistant"] = ha
else:
    ha = sys.modules["homeassistant"]

if "homeassistant.components" not in sys.modules:
    components = types.ModuleType("homeassistant.components")
    components.__path__ = []
    sys.modules["homeassistant.components"] = components
    ha.components = components
else:
    components = sys.modules["homeassistant.components"]

class CoordinatorEntity:
    def __init__(self, coordinator=None):
        self.coordinator = coordinator

class RestoreEntity:
    pass

class SensorEntity:
    pass

class BinarySensorEntity:
    pass

if "homeassistant.components.binary_sensor" not in sys.modules:
    bs = types.ModuleType("homeassistant.components.binary_sensor")
    bs.BinarySensorDeviceClass = MagicMock()
    bs.BinarySensorEntity = BinarySensorEntity
    sys.modules["homeassistant.components.binary_sensor"] = bs
    components.binary_sensor = bs

if "homeassistant.components.sensor" not in sys.modules:
    sensor = types.ModuleType("homeassistant.components.sensor")
    sensor.SensorDeviceClass = MagicMock()
    sensor.SensorEntity = SensorEntity
    sensor.SensorStateClass = MagicMock()
    sys.modules["homeassistant.components.sensor"] = sensor
    components.sensor = sensor

if "homeassistant.helpers" not in sys.modules:
    helpers = types.ModuleType("homeassistant.helpers")
    helpers.__path__ = []
    sys.modules["homeassistant.helpers"] = helpers
    ha.helpers = helpers
else:
    helpers = sys.modules["homeassistant.helpers"]

for hname in ["entity", "entity_platform", "restore_state", "device_registry", "update_coordinator"]:
    if f"homeassistant.helpers.{hname}" not in sys.modules:
        mod = MagicMock()
        sys.modules[f"homeassistant.helpers.{hname}"] = mod
        setattr(helpers, hname, mod)
    else:
        setattr(helpers, hname, sys.modules[f"homeassistant.helpers.{hname}"])

helpers.update_coordinator.CoordinatorEntity = CoordinatorEntity
helpers.restore_state.RestoreEntity = RestoreEntity

for name in ["config_entries", "const", "core", "exceptions", "util"]:
    if f"homeassistant.{name}" not in sys.modules:
        mod = MagicMock()
        sys.modules[f"homeassistant.{name}"] = mod
        setattr(ha, name, mod)
    else:
        setattr(ha, name, sys.modules[f"homeassistant.{name}"])

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

COMPONENT = REPO_ROOT / "custom_components" / "oukitel"
if str(COMPONENT) not in sys.path:
    sys.path.insert(0, str(COMPONENT))

from custom_components.oukitel.binary_sensor import OukitelOnBatteryBinarySensor  # noqa: E402
from custom_components.oukitel.cloud_bridge import CloudBridge  # noqa: E402


class MockCoordinator:
    def __init__(self, data=None):
        self.data = data or {}
        self.is_paused = False
        self.hass = MagicMock()


class MockClient:
    device_key = "test_device_key"
    product_key = "test_product"
    device_name = "Oukitel Test"
    product_name = "P1000E Plus"


class OnBatterySensorTests(unittest.TestCase):
    def setUp(self):
        self.client = MockClient()

    def test_mains_ups_bypass_no_flutter(self):
        """In UPS bypass mode (mains connected with AC load), sensor must stay False regardless of load fluctuations."""
        coord = MockCoordinator({
            "total_input_power": 700.0,
            "total_output_power": 700.0,
            "ac_input": 700.0,
            "dc_input": 0.0,
            "ac_output_power": 700.0,
            "dc_output_power": 0.0,
        })
        sensor = OukitelOnBatteryBinarySensor(coord, self.client)
        self.assertFalse(sensor.is_on)

        # Fluctuation where load spikes by 25W due to inverter/server activity
        coord.data["ac_output_power"] = 725.0
        coord.data["total_output_power"] = 725.0
        self.assertFalse(sensor.is_on)

        # Fluctuation where input reads slightly lower
        coord.data["ac_input"] = 690.0
        coord.data["total_input_power"] = 690.0
        self.assertFalse(sensor.is_on)

    def test_mains_ups_bypass_full_battery_ac_input_zero(self):
        """At 100% SoC in UPS bypass, tag 11 (ac_input) drops to 0W while tag 4 (total_input_power) carries wall load."""
        coord = MockCoordinator({
            "battery_percentage": 100.0,
            "total_input_power": 700.0,
            "total_output_power": 720.0,
            "ac_input": 0.0,
            "dc_input": 0.0,
            "ac_output_power": 720.0,
            "dc_output_power": 0.0,
        })
        sensor = OukitelOnBatteryBinarySensor(coord, self.client)
        self.assertFalse(sensor.is_on)

        from custom_components.oukitel.coordinator import OukitelPredictiveTracker
        tracker = OukitelPredictiveTracker(self.client)
        tracker.update(coord.data)
        self.assertEqual(tracker.operating_mode, "Full")
        self.assertIsNone(tracker.smoothed_discharge_minutes)
        self.assertIsNone(tracker.empty_timestamp)

    def test_predictive_timestamp_5min_deadband(self):
        """Minor wattage jitter (<5 min shift) must NOT churn empty_timestamp in HA activity log."""
        from datetime import datetime, timezone
        from unittest.mock import patch
        from custom_components.oukitel.coordinator import OukitelPredictiveTracker

        fixed_now = datetime(2026, 12, 21, 18, 0, 0, tzinfo=timezone.utc)
        tracker = OukitelPredictiveTracker(self.client)

        with patch("custom_components.oukitel.coordinator.dt_util.utcnow", return_value=fixed_now):
            # Discharging at 500W, 50% of ~1024Wh -> ~61 min
            tracker.update({
                "battery_percentage": 50.0,
                "total_input_power": 0.0,
                "total_output_power": 500.0,
                "ac_input": 0.0,
                "dc_input": 0.0,
                "ac_output_power": 500.0,
                "dc_output_power": 0.0,
            })
            first_ts = tracker.empty_timestamp
            self.assertIsNotNone(first_ts)

            # Small jitter to 510W (~1 min shift) -> timestamp MUST remain unchanged
            tracker.update({
                "battery_percentage": 50.0,
                "total_input_power": 0.0,
                "total_output_power": 510.0,
                "ac_input": 0.0,
                "dc_input": 0.0,
                "ac_output_power": 510.0,
                "dc_output_power": 0.0,
            })
            self.assertEqual(tracker.empty_timestamp, first_ts)

    def test_mains_unplugged_triggers_battery_mode(self):
        """When mains cable is disconnected (ac_in drops to 0), sensor switches to True."""
        coord = MockCoordinator({
            "total_input_power": 0.0,
            "total_output_power": 650.0,
            "ac_input": 0.0,
            "dc_input": 0.0,
            "ac_output_power": 650.0,
            "dc_output_power": 0.0,
        })
        sensor = OukitelOnBatteryBinarySensor(coord, self.client)
        self.assertTrue(sensor.is_on)

    def test_solar_offgrid_behavior(self):
        """When offgrid, solar > load + margin keeps sensor False, load > solar + margin turns sensor True."""
        # Solar exceeds load
        coord = MockCoordinator({
            "total_input_power": 250.0,
            "total_output_power": 100.0,
            "ac_input": 0.0,
            "dc_input": 250.0,
            "ac_output_power": 100.0,
            "dc_output_power": 0.0,
        })
        sensor = OukitelOnBatteryBinarySensor(coord, self.client)
        self.assertFalse(sensor.is_on)

        # Solar drops, load exceeds solar -> battery discharges
        coord.data["dc_input"] = 50.0
        coord.data["total_input_power"] = 50.0
        coord.data["ac_output_power"] = 200.0
        coord.data["total_output_power"] = 200.0
        self.assertTrue(sensor.is_on)


class CloudBridgeDisconnectTests(unittest.IsolatedAsyncioTestCase):
    async def test_disconnect_client_keeps_server_alive(self):
        """disconnect_client must close client connection but leave listening server active."""
        hass = MagicMock()
        mock_task = MagicMock()
        hass.async_create_background_task.return_value = mock_task

        bridge = CloudBridge(hass, on_telemetry=MagicMock(), port=18886)
        mock_server = MagicMock()
        mock_server.close = MagicMock()
        bridge._server = mock_server

        mock_writer = MagicMock()
        mock_writer.close = MagicMock()
        bridge._writer = mock_writer
        bridge._connections.add(mock_writer)

        self.assertTrue(bridge.connected)

        bridge.disconnect_client()

        # Client writer closed and cleared
        mock_writer.close.assert_called_once()
        self.assertFalse(bridge.connected)
        self.assertEqual(len(bridge._connections), 0)

        # Listening server was NOT closed!
        mock_server.close.assert_not_called()
        self.assertIs(bridge._server, mock_server)

    async def test_12h_reconnect_closes_old_writer_with_00a3(self):
        """A new CONNECT must send 0x00A3 {1: 10450, 2: 2} on the previous socket and close it."""
        from unittest.mock import AsyncMock
        from custom_components.oukitel.local_frame import FrameAssembler

        hass = MagicMock()
        bridge = CloudBridge(hass, on_telemetry=MagicMock(), port=18886)

        old_writer = MagicMock()
        old_writer.is_closing.return_value = False
        old_writer.drain = AsyncMock()
        bridge._writer = old_writer
        bridge._down_base = "q/2/d/p11tzc/dev1"
        bridge._connections.add(old_writer)

        new_writer = MagicMock()
        new_writer.is_closing.return_value = False
        new_writer.drain = AsyncMock()

        # Minimal MQTT 3.1.1 CONNECT packet body (proto="MQTT", level=4, flags=0, keepalive=60, cid="dev1")
        connect_body = b"\x00\x04MQTT\x04\x00\x00\x3c\x00\x04dev1"
        await bridge._handle_packet(new_writer, "192.168.1.50:1234", 1, 0, connect_body, FrameAssembler())

        old_writer.write.assert_called_once()
        sent_pkt = old_writer.write.call_args[0][0]
        self.assertIn(b"q/2/d/p11tzc/dev1/sys", sent_pkt)
        old_writer.close.assert_called_once()
        self.assertIs(bridge._writer, new_writer)

    async def test_0044_metadata_frame_filtered_from_telemetry(self):
        """CMD 0x0044 (module SDK version '2.19.0_beta') must NOT reach _on_telemetry."""
        from unittest.mock import AsyncMock
        from custom_components.oukitel.local_frame import FrameAssembler, build_frame, ttlv_encode

        hass = MagicMock()
        on_telemetry = MagicMock()
        bridge = CloudBridge(hass, on_telemetry=on_telemetry, port=18886)
        writer = MagicMock()
        writer.is_closing.return_value = False
        writer.drain = AsyncMock()
        bridge._writer = writer
        bridge._down_base = "q/2/d/p11tzc/dev1"

        # 0x0044 (68) with tag 11 = "2.19.0_beta" on .../sys
        frame_0044 = build_frame(1, 0x0044, ttlv_encode([(11, "str", "2.19.0_beta")]))
        topic = b"q/2/u/p11tzc/dev1/sys"
        pub_body = len(topic).to_bytes(2, "big") + topic + frame_0044
        await bridge._handle_packet(writer, "192.168.1.50:1234", 3, 0, pub_body, FrameAssembler())
        on_telemetry.assert_not_called()

        # Genuine telemetry CMD 0x0014 (20) on .../bus MUST pass through
        frame_0014 = build_frame(2, 0x0014, ttlv_encode([(56, "num", 85)]))
        topic_bus = b"q/2/u/p11tzc/dev1/bus"
        pub_bus = len(topic_bus).to_bytes(2, "big") + topic_bus + frame_0014
        await bridge._handle_packet(writer, "192.168.1.50:1234", 3, 0, pub_bus, FrameAssembler())
        on_telemetry.assert_called_once_with({56: 85})


if __name__ == "__main__":
    unittest.main()
