"""Async TCP session with a station on the local network.

Connects to TCP port 6607, completes the AES handshake, subscribes to
high-frequency telemetry and keeps the stream alive with periodic keepalives.
Decoded telemetry is delivered via a callback as {tag_id: value}.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import struct
import time
from collections.abc import Callable
from typing import Any

from .local_frame import (
    FrameAssembler,
    auth_key_bytes,
    aes_encrypt,
    aes_decrypt,
    build_frame,
    session_token,
    ttlv_decode,
    ttlv_encode,
)
from .local_scan import (
    _CMD_HELLO,
    _CMD_KEEPALIVE,
    _CMD_LOGIN,
    _CMD_LOGIN_OK,
    _CMD_NONCE,
    _CMD_PING,
    _CMD_PONG,
    _CMD_READ,
    _CMD_TELEMETRY,
    _CMD_WRITE,
    _CMD_WRITE_ACK,
    _DEFAULT_READ_TAGS,
    _REPORT_MODE_LAN,
    _TAG_REPORT_MODE,
    _TCP_PORT,
)

_LOGGER = logging.getLogger(__name__)

_CONNECT_TIMEOUT = 15.0
_READ_TIMEOUT = 45.0
_KEEPALIVE_INTERVAL = 10.0
_LEASE_RENEWAL_INTERVAL = 45.0
_INITIAL_TELEMETRY_TIMEOUT = 35.0
_SILENCE_PROBE_THRESHOLD = 35.0
_SESSION_RECYCLE_INTERVAL = 1800.0
_CLOSE_TIMEOUT = 5.0
_WRITE_ACK_TIMEOUT = 3.0
_MIN_FRAME_PACING = 0.05


class LocalSessionError(Exception):
    pass


class LocalAuthError(LocalSessionError):
    pass


class LocalSession:
    """Manages one TCP session with a station: handshake → stream → keepalive loop."""

    def __init__(
        self,
        host: str,
        auth_key_b64: str,
        on_telemetry: Callable[[dict[int, Any]], None],
        read_tags: tuple[int, ...] = _DEFAULT_READ_TAGS,
        lease_renewal_interval: float = _LEASE_RENEWAL_INTERVAL,
    ) -> None:
        self._host = host
        self._key = auth_key_bytes(auth_key_b64)
        self._on_telemetry = on_telemetry
        self._read_tags = read_tags
        self._lease_renewal_interval = lease_renewal_interval
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._assembler = FrameAssembler()
        self._keepalive_task: asyncio.Task | None = None
        self._iv: bytes | None = None
        self._packet_id = 1000
        self._last_rx_time: float = time.monotonic()
        self._last_telemetry_time: float = time.monotonic()
        self._last_subscribe_time: float = time.monotonic()
        self._session_start_time: float = time.monotonic()
        self._got_telemetry: bool = False
        self.recycled: bool = False
        self._write_ack_event = asyncio.Event()
        self._write_ack_lock = asyncio.Lock()
        self._io_write_lock = asyncio.Lock()
        self._last_tx_time: float = 0.0
        self._pending_write_tag: int | None = None

    def _next_pid(self) -> int:
        self._packet_id += 1
        if self._packet_id >= 0xFFFF:
            self._packet_id = 1000
        return self._packet_id

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def connect(self) -> None:
        _LOGGER.debug("oukitel: LAN connecting to %s:%s", self._host, _TCP_PORT)
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self._host, _TCP_PORT),
                timeout=_CONNECT_TIMEOUT,
            )
        except (OSError, asyncio.TimeoutError) as exc:
            raise LocalSessionError(f"Cannot reach {self._host}:{_TCP_PORT}") from exc

        try:
            sock = self._writer.get_extra_info("socket")
            if sock is not None:
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
            _LOGGER.debug("oukitel: LAN TCP socket open, starting handshake")
            await self._handshake()
            _LOGGER.debug("oukitel: LAN subscribing to telemetry")
            await self._subscribe()
            now = time.monotonic()
            self._last_telemetry_time = now
            self._session_start_time = now
            self._keepalive_task = asyncio.ensure_future(self._keepalive_loop())
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        if self._keepalive_task and not self._keepalive_task.done():
            self._keepalive_task.cancel()
            try:
                await asyncio.wait_for(self._keepalive_task, timeout=_CLOSE_TIMEOUT)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
        if self._writer:
            try:
                self._writer.close()
                await asyncio.wait_for(self._writer.wait_closed(), timeout=_CLOSE_TIMEOUT)
            except Exception:
                pass

    async def read_loop(self) -> None:
        """Drive the receive loop; exits when the connection drops or times out."""
        while True:
            try:
                chunk = await asyncio.wait_for(
                    self._reader.read(4096), timeout=_READ_TIMEOUT
                )
            except asyncio.TimeoutError:
                _LOGGER.debug("oukitel: LAN read timeout for %s", self._host)
                return
            if not chunk:
                _LOGGER.debug("oukitel: LAN socket closed by peer")
                return
            self._last_rx_time = time.monotonic()
            for _pid, cmd, payload in self._assembler.feed(chunk):
                await self._handle(cmd, payload)

    async def _write_frame(self, frame: bytes) -> None:
        """Serialize all outbound TCP frames with 50ms minimum pacing to protect the 2-wire STM32 UART."""
        if not self._writer or self._writer.is_closing():
            raise LocalSessionError("LAN socket not connected")
        async with self._io_write_lock:
            if not self._writer or self._writer.is_closing():
                raise LocalSessionError("LAN socket not connected")
            if self._last_tx_time > 0.0:
                elapsed = time.monotonic() - self._last_tx_time
                if elapsed < _MIN_FRAME_PACING:
                    await asyncio.sleep(_MIN_FRAME_PACING - elapsed)
            self._writer.write(frame)
            await self._writer.drain()
            self._last_tx_time = time.monotonic()

    async def send_write(
        self,
        tag: int,
        kind: str,
        value: Any,
        ack_timeout: float = _WRITE_ACK_TIMEOUT,
    ) -> None:
        if not self._writer or self._writer.is_closing() or not self._iv:
            raise LocalSessionError("LAN socket not connected")
        async with self._write_ack_lock:
            self._write_ack_event.clear()
            self._pending_write_tag = tag
            body = ttlv_encode([(tag, kind, value)])
            ciphertext = aes_encrypt(self._key, self._iv, body)
            frame = build_frame(self._next_pid(), _CMD_WRITE, ciphertext)
            try:
                await self._write_frame(frame)
                await asyncio.wait_for(self._write_ack_event.wait(), timeout=ack_timeout)
            except asyncio.TimeoutError as exc:
                raise LocalSessionError(
                    f"No WRITE_ACK or telemetry confirmation for tag {tag} within {ack_timeout:.1f}s"
                ) from exc
            finally:
                self._pending_write_tag = None

    async def request_read(self) -> None:
        """Trigger immediate telemetry ping safely without UART write saturation."""
        await self.send_heartbeat()

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    async def _send_raw(self, cmd: int, payload: bytes = b"") -> None:
        pid = self._next_pid()
        await self._write_frame(build_frame(pid, cmd, payload))

    async def _recv_cmd(self, expected_cmd: int, timeout: float = 10.0) -> bytes:
        deadline = asyncio.get_event_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_event_loop().time()
            if remaining <= 0:
                raise LocalSessionError(f"Timeout waiting for cmd {expected_cmd:#06x}")
            try:
                chunk = await asyncio.wait_for(self._reader.read(4096), timeout=remaining)
            except asyncio.TimeoutError:
                raise LocalSessionError(f"Timeout waiting for cmd {expected_cmd:#06x}")
            if not chunk:
                raise LocalSessionError("Connection closed during handshake")
            for _pid, cmd, payload in self._assembler.feed(chunk):
                if cmd == expected_cmd:
                    return payload

    async def _handshake(self) -> None:
        _LOGGER.debug("oukitel: LAN sending CMD_HELLO (%s)", _CMD_HELLO)
        await self._send_raw(_CMD_HELLO)

        nonce_payload = await self._recv_cmd(_CMD_NONCE)
        _LOGGER.debug("oukitel: LAN received CMD_NONCE (%s bytes)", len(nonce_payload))
        nonce_fields = ttlv_decode(nonce_payload)
        nonce_str = next(
            (v for v in nonce_fields.values() if isinstance(v, str)), None
        )
        if not nonce_str:
            raise LocalAuthError("Device did not send a nonce")

        self._iv = nonce_str.encode()
        _LOGGER.debug("oukitel: LAN extracted nonce and set session IV")

        token = session_token(self._key, nonce_str)
        token_bytes = token.encode()
        login_body = struct.pack(">H", (2 << 3) | 3) + struct.pack(">H", len(token_bytes)) + token_bytes
        _LOGGER.debug("oukitel: LAN sending CMD_LOGIN token")
        await self._send_raw(_CMD_LOGIN, login_body)

        result_payload = await self._recv_cmd(_CMD_LOGIN_OK)
        result_fields = ttlv_decode(result_payload)
        _LOGGER.debug("oukitel: LAN CMD_LOGIN_OK raw hex: %s, parsed fields: %s", result_payload.hex(), result_fields)
        
        result = next(
            (v for v in result_fields.values() if isinstance(v, (int, float))),
            None,
        )
        if result == 0:
            _LOGGER.info("oukitel: LAN login OK! Handshake succeeded with %s", self._host)
            return

        raise LocalAuthError(f"Station rejected login (result={result}, fields={result_fields})")

    async def send_heartbeat(self) -> None:
        """Send lightweight Quectel heartbeat ping (cmd 28727) with empty payload."""
        if not self._writer or self._writer.is_closing() or not self._iv:
            return
        hb_cipher = aes_encrypt(self._key, self._iv, b"")
        await self._write_frame(build_frame(self._next_pid(), _CMD_PING, hb_cipher))

    async def _subscribe(self) -> None:
        # 1. Mode high-frequency LAN (cmd 19): tag 100 = 1 (局域网高频上报 - LAN high frequency report)
        body = ttlv_encode([(_TAG_REPORT_MODE, "num", 1)])
        ciphertext = aes_encrypt(self._key, self._iv, body)
        await self._write_frame(build_frame(self._next_pid(), _CMD_WRITE, ciphertext))
        self._last_subscribe_time = time.monotonic()

        # 2. Real Heartbeat (cmd 28727 / _CMD_PING) paced via _write_frame to trigger initial response
        await self.send_heartbeat()

    async def resubscribe(self) -> None:
        """Re-arm high-frequency reporting on an existing socket without read storm."""
        if not self._writer or self._writer.is_closing() or not self._iv:
            return
        body = ttlv_encode([(_TAG_REPORT_MODE, "num", 1)])
        ciphertext = aes_encrypt(self._key, self._iv, body)
        await self._write_frame(build_frame(self._next_pid(), _CMD_WRITE, ciphertext))
        self._last_subscribe_time = time.monotonic()

    async def _keepalive_loop(self) -> None:
        failures = 0
        while True:
            try:
                await asyncio.sleep(_KEEPALIVE_INTERVAL)
                now = time.monotonic()
                telemetry_silence = now - self._last_telemetry_time

                # If no telemetry frames have arrived for > threshold, the station has ceased streaming.
                # Do NOT keep the socket artificially alive with pings. Drop the connection cleanly so
                # the coordinator can fall back to Cloud and reconnect cleanly.
                threshold = _SILENCE_PROBE_THRESHOLD if self._got_telemetry else _INITIAL_TELEMETRY_TIMEOUT
                if telemetry_silence >= threshold:
                    _LOGGER.warning(
                        "oukitel: LAN telemetry quiet for %.1fs (threshold %.1fs, got_telemetry=%s) -> closing session",
                        telemetry_silence,
                        threshold,
                        self._got_telemetry,
                    )
                    if self._writer and not self._writer.is_closing():
                        self._writer.close()
                    break

                # Periodic session recycling: close socket cleanly every 30 minutes to free Quectel FCM100D per-session heap
                if self._got_telemetry and (now - self._session_start_time >= _SESSION_RECYCLE_INTERVAL):
                    self.recycled = True
                    _LOGGER.info(
                        "oukitel: LAN session periodic recycling (%.0f min) to free microcontroller session buffers",
                        _SESSION_RECYCLE_INTERVAL / 60.0,
                    )
                    if self._writer and not self._writer.is_closing():
                        self._writer.close()
                    break

                # Only send frames when the connection is actively delivering telemetry (< 10s silence).
                # Proactively renew the firmware Tag 100 = 1 lease while healthy (45s default, 20s on P1000/P1500 Plus),
                # and never write anything into a silent/stalled socket during a Wi-Fi drop.
                if telemetry_silence < _KEEPALIVE_INTERVAL:
                    if self._got_telemetry and (now - self._last_subscribe_time >= self._lease_renewal_interval):
                        await self.resubscribe()
                    else:
                        await self.send_heartbeat()
                failures = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures += 1
                _LOGGER.debug("oukitel: LAN keepalive tick failed (%s/3): %s", failures, exc)
                if failures >= 3:
                    _LOGGER.debug("oukitel: LAN keepalive failed 3 consecutive times, aborting keepalive loop")
                    if self._writer and not self._writer.is_closing():
                        self._writer.close()
                    break

    async def _handle(self, cmd: int, payload: bytes) -> None:
        if cmd in (_CMD_PING, _CMD_PONG, _CMD_KEEPALIVE):
            if cmd == _CMD_PING:
                await self._send_raw(_CMD_PONG)
            return
        if cmd == _CMD_WRITE_ACK:
            self._write_ack_event.set()
            return
        if cmd in (_CMD_TELEMETRY, _CMD_READ, _CMD_WRITE, 18, 20, 21, 36, 38):
            try:
                data = aes_decrypt(self._key, self._iv, payload)
                fields = ttlv_decode(data)
                if fields:
                    self._got_telemetry = True
                    self._last_telemetry_time = time.monotonic()
                    if self._pending_write_tag is not None and self._pending_write_tag in fields:
                        self._write_ack_event.set()
                    self._on_telemetry(fields)
            except Exception as exc:
                _LOGGER.debug("oukitel: Could not decode frame cmd=%s: %s", cmd, exc)
        else:
            _LOGGER.debug("oukitel: Unknown LAN frame received: cmd=%s (%#06x), len=%s", cmd, cmd, len(payload))
