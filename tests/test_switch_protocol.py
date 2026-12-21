import sys
import types
import unittest
from unittest.mock import MagicMock
from pathlib import Path

# Mock homeassistant namespace so unit tests can run in environments without HA installed
if "homeassistant" not in sys.modules:
    ha = types.ModuleType("homeassistant")
    ha.__path__ = []
    sys.modules["homeassistant"] = ha
    sys.modules["homeassistant.config_entries"] = MagicMock()
    sys.modules["homeassistant.const"] = MagicMock()
    sys.modules["homeassistant.core"] = MagicMock()
    sys.modules["homeassistant.exceptions"] = MagicMock()
    sys.modules["homeassistant.helpers"] = MagicMock()
    sys.modules["homeassistant.helpers.update_coordinator"] = MagicMock()
    sys.modules["homeassistant.util"] = MagicMock()

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from custom_components.oukitel.coordinator import OukitelDataCoordinator  # noqa: E402


class DummyClient:
    def __init__(self, product_key=None, product_name=None, device_name=None):
        self.product_key = product_key
        self.product_name = product_name
        self.device_name = device_name
        self.device_key = "test_key"


class DummyCoord(OukitelDataCoordinator):
    pass

    def __init__(self, client, lan_state=None, data=None):
        self.client = client
        self._use_struct_switch_protocol = None
        self._lan_state = lan_state if lan_state is not None else {}
        self.data = data if data is not None else {}
        self._user_overrides = {}
        self._override_prior_values = {}
        self.last_user_command_time = 0.0


class SwitchProtocolDetectionTests(unittest.TestCase):
    def test_bp2000_product_key_uses_struct(self):
        coord = DummyCoord(DummyClient(product_key="p11ssr"))
        self.assertTrue(coord._detect_switch_protocol())

    def test_bp2000_name_uses_struct(self):
        coord = DummyCoord(DummyClient(product_name="Oukitel BP2000 Pro"))
        self.assertTrue(coord._detect_switch_protocol())

    def test_p2001_plus_product_key_uses_flat(self):
        coord = DummyCoord(DummyClient(product_key="p11wn7"))
        self.assertFalse(coord._detect_switch_protocol())

    def test_p1000_plus_p11uve_uses_flat(self):
        """Regression test for Issue #8: p11uve (P1000 Plus / P1500 Plus) must use flat tags."""
        coord = DummyCoord(DummyClient(product_key="p11uve", product_name="P1000PLUS/P1500PLUS"))
        # Even if tag 6 is a dict in telemetry (as on all P-series stations)
        coord._lan_state = {6: {2: 400}}
        self.assertFalse(coord._detect_switch_protocol())

    def test_p2001_plus_g2_device_name_uses_flat(self):
        """Pete's station: 2001_plus_g2 must use flat tags."""
        coord = DummyCoord(DummyClient(device_name="2001_plus_g2_4362"))
        coord._lan_state = {6: {2: 450}, 9: {1: 0}}
        self.assertFalse(coord._detect_switch_protocol())

    def test_flat_tags_in_telemetry_force_flat(self):
        coord = DummyCoord(DummyClient(product_key="unknown"), lan_state={46: False})
        self.assertFalse(coord._detect_switch_protocol())

    def test_default_fallback_is_flat(self):
        coord = DummyCoord(DummyClient())
        self.assertFalse(coord._detect_switch_protocol())

    def test_bp2000_pro_48v_name_uses_struct(self):
        """Issue #10: 2000/Pro-48V must be detected as struct protocol."""
        coord = DummyCoord(DummyClient(product_name="2000/Pro-48V"))
        self.assertTrue(coord._detect_switch_protocol())

    def test_failed_write_rollback_restores_prior_cached_values(self):
        """Issue #10: async_clear_user_override must restore pre-override values in data and _lan_state."""
        coord = DummyCoord(
            DummyClient(),
            lan_state={"ac_switch": False, 43: False},
            data={"ac_switch": False, 43: False, "43": False},
        )
        coord.async_set_user_override("ac_switch", True, ttl=30.0, min_hold=4.0)
        self.assertTrue(coord.data["ac_switch"])
        self.assertTrue(coord._lan_state["ac_switch"])

        # Simulate failed write rollback
        coord.async_clear_user_override("ac_switch")
        self.assertFalse(coord.data["ac_switch"])
        self.assertFalse(coord.data[43])
        self.assertFalse(coord.data["43"])
        self.assertFalse(coord._lan_state["ac_switch"])
        self.assertFalse(coord._lan_state[43])

    def test_cold_boot_offline_has_no_zero_defaults_and_is_stale(self):
        """Issue #10: cold boot while station is offline must not fabricate 0s and must flag telemetry_stale."""
        import time
        from custom_components.oukitel.coordinator import _build_paused_data

        self.assertEqual(_build_paused_data(None), {})

        client = DummyClient()
        client.is_online = False
        coord = DummyCoord(client)
        coord._lan_last_report = None
        coord._has_received_telemetry = False
        coord._created_at = time.monotonic() - 10.0

        self.assertTrue(coord.telemetry_stale)
        self.assertGreaterEqual(coord.last_telemetry_age, 9)

    def test_send_write_waits_for_write_ack_or_times_out(self):
        """Issue #10: send_write must wait for CMD 28726 WRITE_ACK and raise on timeout."""
        import asyncio
        import base64
        from custom_components.oukitel.local_session import LocalSession, LocalSessionError
        from custom_components.oukitel.local_scan import _CMD_WRITE_ACK

        class FakeWriter:
            def __init__(self):
                self.written = []
            def is_closing(self):
                return False
            def write(self, data):
                self.written.append(data)
            async def drain(self):
                pass

        async def _run():
            key_b64 = base64.b64encode(b"0123456789abcdef").decode()
            sess = LocalSession("127.0.0.1", key_b64, lambda _: None)
            sess._writer = FakeWriter()
            sess._iv = b"1234567890123456"

            # 1. Timeout when no WRITE_ACK arrives
            with self.assertRaises(LocalSessionError):
                await sess.send_write(6, "struct", [(1, "bool", False)], ack_timeout=0.05)

            # 2. Succeeds when _CMD_WRITE_ACK arrives
            async def _deliver_ack():
                await asyncio.sleep(0.02)
                await sess._handle(_CMD_WRITE_ACK, b"")

            ack_task = asyncio.create_task(_deliver_ack())
            await sess.send_write(6, "struct", [(1, "bool", True)], ack_timeout=0.5)
            await ack_task

        asyncio.run(_run())

    def test_lan_lease_renewal_interval_per_model(self):
        """Issue #14: P1000/P1500 Plus (p11uve) use 20s lease renewal; P2001 Plus uses 45s."""
        c_p1500 = DummyCoord(DummyClient(product_key="p11uve", product_name="P1500 Plus"))
        self.assertEqual(c_p1500._lan_lease_renewal_interval(), 20.0)

        c_p2001 = DummyCoord(DummyClient(product_key="p11wN7", product_name="P2001-PLUS-TT"))
        self.assertEqual(c_p2001._lan_lease_renewal_interval(), 45.0)

    def test_frame_assembler_resyncs_on_corrupt_giant_length(self):
        """Corrupt 0xAAAA header with body_len > 4096 must immediately resync to the next valid frame."""
        from custom_components.oukitel.local_frame import FrameAssembler, build_frame

        asm = FrameAssembler()
        corrupt_prefix = b"\xaa\xaa\xea\x60\x00"  # body_len = 60000
        valid_frame = build_frame(1001, 28728, b"")
        frames = asm.feed(corrupt_prefix + valid_frame)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0][0], 1001)
        self.assertEqual(frames[0][1], 28728)

    def test_failed_handshake_closes_tcp_writer_no_zombie_socket(self):
        """Failed handshake after TCP open_connection must immediately close the StreamWriter."""
        import asyncio
        import base64
        from unittest.mock import patch
        from custom_components.oukitel.local_session import LocalSession, LocalSessionError

        class ClosableWriter:
            def __init__(self):
                self.closed = False
            def get_extra_info(self, name):
                return None
            def is_closing(self):
                return self.closed
            def write(self, data):
                pass
            async def drain(self):
                pass
            def close(self):
                self.closed = True
            async def wait_closed(self):
                pass

        class EOFReader:
            async def read(self, n):
                return b""  # Peer drops during handshake -> LocalSessionError

        async def _run():
            writer = ClosableWriter()
            reader = EOFReader()
            key_b64 = base64.b64encode(b"0123456789abcdef").decode()
            sess = LocalSession("127.0.0.1", key_b64, lambda _: None)

            async def _fake_open_conn(host, port):
                return reader, writer

            with patch("asyncio.open_connection", side_effect=_fake_open_conn):
                with self.assertRaises(LocalSessionError):
                    await sess.connect()
            self.assertTrue(writer.closed)

        asyncio.run(_run())

    def test_uart_frame_pacing_enforces_minimum_gap(self):
        """Consecutive frames sent on LocalSession must be spaced by ~50ms to protect 2-wire UART."""
        import asyncio
        import base64
        import time
        from custom_components.oukitel.local_session import LocalSession

        class TimestampWriter:
            def __init__(self):
                self.timestamps = []
            def is_closing(self):
                return False
            def write(self, data):
                self.timestamps.append(time.monotonic())
            async def drain(self):
                pass

        async def _run():
            key_b64 = base64.b64encode(b"0123456789abcdef").decode()
            sess = LocalSession("127.0.0.1", key_b64, lambda _: None)
            writer = TimestampWriter()
            sess._writer = writer
            sess._iv = b"1234567890123456"
            await sess.send_heartbeat()
            await sess.send_heartbeat()
            self.assertEqual(len(writer.timestamps), 2)
            self.assertGreaterEqual(writer.timestamps[1] - writer.timestamps[0], 0.04)

        asyncio.run(_run())

    def test_periodic_30m_session_recycle_is_active(self):
        """Regression guard: 30-minute session recycling (_SESSION_RECYCLE_INTERVAL = 1800s) must remain enabled to prevent FCM100D per-session heap exhaustion."""
        import asyncio
        import base64
        import time
        from unittest.mock import patch
        from custom_components.oukitel import local_session

        self.assertEqual(local_session._SESSION_RECYCLE_INTERVAL, 1800.0)

        class RecycleWriter:
            def __init__(self):
                self.closed = False
            def is_closing(self):
                return self.closed
            def close(self):
                self.closed = True

        async def _run():
            key_b64 = base64.b64encode(b"0123456789abcdef").decode()
            sess = local_session.LocalSession("127.0.0.1", key_b64, lambda _: None)
            writer = RecycleWriter()
            sess._writer = writer
            sess._got_telemetry = True
            sess._last_telemetry_time = time.monotonic()
            sess._session_start_time = time.monotonic() - 1805.0

            async def _fast_sleep(_):
                return None

            with patch("asyncio.sleep", side_effect=_fast_sleep):
                await sess._keepalive_loop()

            self.assertTrue(sess.recycled)
            self.assertTrue(writer.closed)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
